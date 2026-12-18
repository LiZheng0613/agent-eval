<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import type {
  CaseFieldDefinition,
  CaseFieldDefinitionPayload,
  CaseFieldOption,
  CaseFieldType,
} from '../../types'
import { isConfirmOpen, useConfirm } from '../../composables/useConfirm'
import SelectButton from '../../components/SelectButton.vue'

const props = defineProps<{
  fields: CaseFieldDefinition[]
  canUpdate: boolean
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'create-field', payload: CaseFieldDefinitionPayload): void
  (event: 'update-field', payload: {
    id: number
    payload: Partial<CaseFieldDefinitionPayload>
  }): void
  (event: 'delete-field', id: number): void
}>()

const confirm = useConfirm()
const drawerRef = ref<HTMLElement | null>(null)
let lastFocused: HTMLElement | null = null
const editingId = ref<number | null>(null)
const pending = ref<{
  mode: 'create' | 'update'
  key?: string
  id?: number
  label: string
} | null>(null)

// 只有父级字段目录真正出现新增/更新后才清空表单；API 失败时保留用户输入。
watch(
  () => props.fields,
  () => {
    const action = pending.value
    if (!action) return
    const hit =
      action.mode === 'create'
        ? props.fields.some((field) => field.key === action.key)
        : props.fields.some(
            (field) => field.id === action.id && field.label === action.label,
          )
    if (hit) {
      pending.value = null
      resetForm()
    }
  },
  { deep: true },
)

const form = reactive<{
  key: string
  label: string
  field_type: CaseFieldType
  applies_to: NonNullable<CaseFieldDefinitionPayload['applies_to']>
  optionsText: string
  showInList: boolean
  required: boolean
  defaultValueText: string
}>({
  key: '',
  label: '',
  field_type: 'TEXT',
  applies_to: 'ALL',
  optionsText: '',
  showInList: true,
  required: false,
  defaultValueText: '',
})

function parseOptions(): CaseFieldOption[] | null {
  const options = form.optionsText
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const [value, label] = line.split('|').map((item) => item.trim())
      return { value: value || label, label: label || value }
    })
  return options.length ? options : null
}

function optionsText(field: CaseFieldDefinition): string {
  return (field.options ?? []).map((option) => `${option.value}|${option.label}`).join('\n')
}

function defaultValueText(field: CaseFieldDefinition): string {
  const value = field.default_value
  if (value === null || value === undefined) return ''
  return Array.isArray(value) ? value.map(String).join(',') : String(value)
}

function parseDefaultValue(): unknown {
  const text = form.defaultValueText.trim()
  if (!text) return null
  if (form.field_type === 'NUMBER') {
    const number = Number(text)
    return Number.isFinite(number) ? number : text
  }
  if (form.field_type === 'BOOLEAN') {
    return ['true', '1', 'yes', '是'].includes(text.toLowerCase())
  }
  if (form.field_type === 'MULTI_SELECT') {
    return text.replace(/，/g, ',').split(',').map((item) => item.trim()).filter(Boolean)
  }
  return text
}

function resetForm(): void {
  editingId.value = null
  form.key = ''
  form.label = ''
  form.field_type = 'TEXT'
  form.applies_to = 'ALL'
  form.optionsText = ''
  form.showInList = true
  form.required = false
  form.defaultValueText = ''
}

function startEdit(field: CaseFieldDefinition): void {
  editingId.value = field.id
  form.key = field.key
  form.label = field.label
  form.field_type = field.field_type
  form.applies_to = field.applies_to
  form.optionsText = optionsText(field)
  form.showInList = field.show_in_list
  form.required = field.required
  form.defaultValueText = defaultValueText(field)
}

function submit(): void {
  if (!form.label.trim()) return
  const shared = {
    label: form.label.trim(),
    field_type: form.field_type,
    applies_to: form.applies_to,
    options: parseOptions(),
    required: form.required,
    default_value: parseDefaultValue(),
    show_in_list: form.showInList,
  }
  if (editingId.value !== null) {
    pending.value = {
      mode: 'update',
      id: editingId.value,
      label: shared.label,
    }
    emit('update-field', { id: editingId.value, payload: shared })
  } else {
    if (!form.key.trim()) return
    pending.value = { mode: 'create', key: form.key.trim(), label: shared.label }
    emit('create-field', { key: form.key.trim(), ...shared })
  }
}

async function requestDelete(field: CaseFieldDefinition): Promise<void> {
  const ok = await confirm({
    title: '软删除自定义字段',
    message: `确定停用字段「${field.label}」吗？`,
    detail: '已有用例中的历史值会保留，但该字段不再出现在新建 / 编辑入口。',
    confirmText: '停用字段',
    cancelText: '取消',
    tone: 'warning',
    icon: 'warning',
  })
  if (!ok) return
  emit('delete-field', field.id)
}

function isVisibleElement(element: HTMLElement): boolean {
  if (!element.isConnected) return false
  if (element.getAttribute('aria-hidden') === 'true' || element.hidden) return false
  const style = window.getComputedStyle(element)
  return style.display !== 'none' && style.visibility !== 'hidden'
}

/** 字段抽屉之上还有确认框 / 其它弹窗时，Esc 与 Tab 不得越过顶层。 */
function hasHigherModal(): boolean {
  if (isConfirmOpen()) return true
  const self = drawerRef.value
  if (!self) return false
  const candidates = Array.from(
    document.querySelectorAll<HTMLElement>(
      '[role="dialog"], [role="alertdialog"], [aria-modal="true"], .modal-overlay, .confirm-overlay, [role="dialog"][aria-modal="true"]',
    ),
  )
  return candidates.some((candidate) => {
    if (candidate === self || self.contains(candidate) || candidate.contains(self)) return false
    // 视图设置抽屉（z-40）位于字段抽屉（z-60）之下，不属于更高层弹窗。
    if (candidate.closest('.case-drawer-backdrop')) return false
    return isVisibleElement(candidate)
  })
}

function focusableElements(): HTMLElement[] {
  if (!drawerRef.value) return []
  return Array.from(
    drawerRef.value.querySelectorAll<HTMLElement>(
      'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  ).filter(isVisibleElement)
}

function onDrawerKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    if (hasHigherModal()) return
    event.preventDefault()
    event.stopPropagation()
    emit('close')
    return
  }
  if (event.key !== 'Tab') return
  if (hasHigherModal()) return
  const nodes = focusableElements()
  if (!nodes.length) {
    event.preventDefault()
    drawerRef.value?.focus()
    return
  }
  const first = nodes[0]
  const last = nodes[nodes.length - 1]
  const active = document.activeElement
  if (event.shiftKey) {
    if (active === first || active === drawerRef.value || !drawerRef.value?.contains(active)) {
      event.preventDefault()
      last.focus()
    }
  } else if (active === last || !drawerRef.value?.contains(active)) {
    event.preventDefault()
    first.focus()
  }
}

onMounted(() => {
  lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
  window.addEventListener('keydown', onDrawerKeydown, true)
  void nextTick(() => drawerRef.value?.focus())
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onDrawerKeydown, true)
  const target = lastFocused
  lastFocused = null
  if (target && document.contains(target)) target.focus()
})
</script>

<template>
  <div class="case-drawer-overlay" @click.self="emit('close')">
    <section
      ref="drawerRef"
      class="case-drawer case-field-drawer"
      role="dialog"
      aria-modal="true"
      aria-label="自定义字段管理"
      tabindex="-1"
    >
      <header class="case-drawer__head">
        <div>
          <h3>自定义字段</h3>
          <p class="case-drawer__sub">字段创建后可立即用于表格列、搜索条件、默认过滤与左侧聚合。</p>
        </div>
        <button type="button" class="case-icon-btn" aria-label="关闭" @click="emit('close')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true">
            <path d="M6 6l12 12M18 6 6 18" />
          </svg>
        </button>
      </header>

      <div class="case-drawer__body">
        <div class="case-drawer__section-title">
          字段目录（{{ fields.length }} / 30）
        </div>
        <div v-for="field in fields" :key="field.id" class="case-field-row">
          <span class="case-field-row__label">
            {{ field.label }}
            <span class="case-code-mono">{{ field.key }}</span>
          </span>
          <span class="case-badge-soft">{{ field.field_type }}</span>
          <span v-if="field.required" class="case-badge-soft is-warn">必填</span>
          <button
            v-if="canUpdate && !field.is_system"
            type="button"
            class="case-icon-btn"
            title="编辑字段"
            @click="startEdit(field)"
          >
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17v3Z" />
              <path d="m14.5 6.5 3 3" />
            </svg>
          </button>
          <button
            v-if="canUpdate && !field.is_system"
            type="button"
            class="case-icon-btn"
            title="软删除字段"
            @click="requestDelete(field)"
          >
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M4 7h16M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2m-9 0 1 13a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1l1-13" />
            </svg>
          </button>
        </div>
        <div v-if="!fields.length" class="case-explorer-hint">暂无自定义字段</div>

        <template v-if="canUpdate">
          <div class="case-drawer__section-title">
            {{ editingId === null ? '新建自定义字段' : '编辑自定义字段' }}
          </div>
          <div class="case-form-grid">
            <label>
              字段 key
              <input
                v-model="form.key"
                class="input case-field-form__key"
                placeholder="business_line"
                :disabled="editingId !== null"
              />
            </label>
            <label>
              展示名称
              <input v-model="form.label" class="input case-field-form__label" placeholder="业务线" />
            </label>
            <label>
              类型
              <select v-model="form.field_type" class="input case-field-form__type">
                <SelectButton />
                <option v-for="type in (['TEXT', 'TEXTAREA', 'NUMBER', 'SELECT', 'MULTI_SELECT', 'DATE', 'DATETIME', 'USER', 'URL', 'BOOLEAN'] as const)" :key="type" :value="type">
                  {{ type }}
                </option>
              </select>
            </label>
            <label>
              适用范围
              <select v-model="form.applies_to" class="input case-field-form__applies-to">
                <SelectButton />
                <option value="ALL">全部</option>
                <option value="SINGLE">单轮</option>
                <option value="STATIC_MULTI">静态多轮</option>
                <option value="DYNAMIC_MULTI">动态多轮</option>
              </select>
            </label>
            <label v-if="form.field_type === 'SELECT' || form.field_type === 'MULTI_SELECT'" class="case-form-grid__full">
              选项（每行 value|label）
              <textarea v-model="form.optionsText" class="input case-field-form__options" rows="3" />
            </label>
            <label class="case-form-grid__full">
              默认值（留空表示无默认值）
              <input v-model="form.defaultValueText" class="input case-field-form__default" placeholder="可选" />
            </label>
            <label class="case-form-grid__full case-field-row__toggle">
              <input v-model="form.required" class="case-field-form__required" type="checkbox" />
              <span>必填字段</span>
            </label>
            <label class="case-form-grid__full case-field-row__toggle">
              <input v-model="form.showInList" class="case-field-form__show-in-list" type="checkbox" />
              <span>默认加入表格列</span>
            </label>
          </div>
          <div class="case-field-form__actions">
            <button type="button" class="case-toolbar-btn case-toolbar-btn--primary case-field-form__submit" @click="submit">
              {{ editingId === null ? '创建字段' : '保存修改' }}
            </button>
            <button v-if="editingId !== null" type="button" class="case-toolbar-btn" @click="resetForm">
              取消
            </button>
          </div>
        </template>
      </div>
    </section>
  </div>
</template>
