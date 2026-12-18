<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type {
  CaseColumnDescriptor,
  CaseFilterDescriptor,
  CaseSavedView,
  CaseViewScope,
  CaseWorkbenchConfig,
} from '../../types'
import { isConfirmOpen } from '../../composables/useConfirm'
import { copyConfig, defaultWorkbenchConfig, moveColumn } from '../../utils/caseWorkbench'
import SelectButton from '../../components/SelectButton.vue'

const props = defineProps<{
  modelValue: boolean
  config: CaseWorkbenchConfig
  views: CaseSavedView[]
  activeViewId: number | null
  defaultViewId: number | null
  dirty: boolean
  canUpdate: boolean
  columnCatalog: CaseColumnDescriptor[]
  filterCatalog: CaseFilterDescriptor[]
  identity?: {
    name: string
    description: string | null
    scope: CaseViewScope
  }
  creatingNewView?: boolean
  saving?: boolean
}>()

const emit = defineEmits<{
  (event: 'minimize'): void
  (event: 'discard'): void
  (event: 'update', config: CaseWorkbenchConfig): void
  (event: 'new-view', config: CaseWorkbenchConfig): void
  (event: 'update-identity', patch: {
    name?: string
    description?: string | null
    scope?: CaseViewScope
  }): void
  (event: 'select-view', view: CaseSavedView): void
  (event: 'select-system'): void
  (event: 'save', payload: {
    name: string
    scope: CaseViewScope
    description: string | null
    forceCreate: boolean
    applyScope: boolean
    makeDefault: boolean
  }): void
  (event: 'set-default', viewId: number | null): void
  (event: 'delete-view', id: number): void
  (event: 'copy-view', id: number): void
  (event: 'export-view', id: number): void
  (event: 'import-view', payload: Record<string, unknown>, scope: CaseViewScope): void
  (event: 'open-fields'): void
}>()

const name = ref('默认视图')
const description = ref('')
const scope = ref<CaseViewScope>('PERSONAL')
const scopeChanged = ref(false)
const importInput = ref<HTMLInputElement | null>(null)
const drawerRef = ref<HTMLElement | null>(null)
let lastFocused: HTMLElement | null = null

const canShareTeam = computed(() => props.canUpdate)
const isCreatingNew = computed(() => props.creatingNewView === true)

function isVisibleOverlay(element: HTMLElement): boolean {
  if (!element.isConnected) return false
  if (element.getAttribute('aria-hidden') === 'true' || element.hidden) return false
  const style = window.getComputedStyle(element)
  return style.display !== 'none' && style.visibility !== 'hidden'
}

/**
 * 是否存在叠在本抽屉之上的弹窗 / 抽屉 / 遮罩。
 * 覆盖 BaseModal、ConfirmDialog、嵌套的 CaseFieldDrawer 以及任意可见 dialog/overlay，
 * 确保 Esc 只关最上层、Tab 不被拉回下层抽屉。
 */
function hasHigherModal(): boolean {
  if (isConfirmOpen()) return true
  const self = drawerRef.value
  if (!self) return false
  const candidates = Array.from(
    document.querySelectorAll<HTMLElement>(
      '[role="dialog"], [role="alertdialog"], [aria-modal="true"], .modal-overlay, .confirm-overlay, .case-drawer-overlay, .case-drawer-backdrop, .case-field-drawer',
    ),
  )
  return candidates.some((candidate) => {
    if (candidate === self || self.contains(candidate) || candidate.contains(self)) return false
    return isVisibleOverlay(candidate)
  })
}

function minimize(): void {
  emit('minimize')
}

function focusableElements(): HTMLElement[] {
  if (!drawerRef.value) return []
  return Array.from(
    drawerRef.value.querySelectorAll<HTMLElement>(
      'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((element) => {
    if (element.getAttribute('aria-hidden') === 'true' || element.hidden) return false
    const style = window.getComputedStyle(element)
    if (style.display === 'none' || style.visibility === 'hidden') return false
    return element.offsetParent !== null || style.display !== 'none'
  })
}

function onDrawerKeydown(event: KeyboardEvent): void {
  if (!props.modelValue) return
  if (event.key === 'Escape') {
    // 嵌套确认框 / 其他弹窗打开时，Esc 只关闭最上层，不关闭本抽屉。
    if (hasHigherModal()) return
    event.preventDefault()
    event.stopPropagation()
    minimize()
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

function handleWindowKeydown(event: KeyboardEvent): void {
  onDrawerKeydown(event)
}

watch(
  () => props.modelValue,
  (open, wasOpen) => {
    if (open && !wasOpen) {
      lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
      void nextTick(() => drawerRef.value?.focus())
    } else if (!open && wasOpen) {
      const target = lastFocused
      lastFocused = null
      if (target && document.contains(target)) void nextTick(() => target.focus())
    }
  },
  { immediate: true },
)

if (typeof window !== 'undefined') {
  window.addEventListener('keydown', handleWindowKeydown, true)
}
onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleWindowKeydown, true)
  if (props.modelValue) {
    lastFocused = null
  }
})

const activeView = computed(
  () => props.views.find((view) => view.id === props.activeViewId) ?? null,
)

function syncIdentity(): void {
  const baseScope = activeView.value?.scope ?? 'PERSONAL'
  if (props.identity) {
    name.value = props.identity.name
    description.value = props.identity.description ?? ''
    scope.value = canShareTeam.value ? props.identity.scope : 'PERSONAL'
    scopeChanged.value = props.creatingNewView === true
      ? false
      : scope.value !== baseScope
    return
  }
  const view = activeView.value
  name.value = view?.name ?? '默认视图'
  description.value = view?.description ?? ''
  scope.value = canShareTeam.value ? (view?.scope ?? 'PERSONAL') : 'PERSONAL'
  scopeChanged.value = false
}

watch(
  () => [props.modelValue, props.activeViewId, props.views] as const,
  ([open]) => {
    if (!open) return
    syncIdentity()
  },
  { immediate: true, deep: false },
)

const layoutOptions: Array<{ value: CaseWorkbenchConfig['layout']; label: string }> = [
  { value: 'TABLE', label: '表格视图' },
  { value: 'CARD', label: '卡片墙' },
  { value: 'SPLIT', label: '列表 + 详情分栏' },
]

const densityOptions = [
  { value: 'COMPACT', label: '紧凑（高密度）' },
  { value: 'COMFORTABLE', label: '舒适（默认）' },
  { value: 'LOOSE', label: '宽松' },
] as const

const columnItems = computed(() =>
  props.config.columns.map((column) => {
    const descriptor = props.columnCatalog.find((item) => item.key === column.key)
    return {
      ...column,
      label: descriptor?.label ?? column.key,
      system: descriptor?.system ?? false,
    }
  }),
)

const facetOptions = computed(() =>
  props.columnCatalog
    .filter((descriptor) => descriptor.supportsFacet)
    .map((descriptor) => ({ value: descriptor.key, label: descriptor.label })),
)

const groupOptions = computed(() => [
  { value: '', label: '不分组' },
  ...props.columnCatalog
    .filter((descriptor) => descriptor.supportsGrouping)
    .map((descriptor) => ({ value: descriptor.key, label: descriptor.label })),
])

const sortOptions = computed(() =>
  props.columnCatalog
    .filter((descriptor) => descriptor.supportsSorting)
    .map((descriptor) => ({ value: descriptor.key, label: descriptor.label })),
)

const presetFieldOptions = computed(() =>
  props.filterCatalog.filter(
    (descriptor) => descriptor.key !== 'keyword' && descriptor.key !== 'exec_env_id',
  ),
)

function patch(partial: Partial<CaseWorkbenchConfig>): void {
  emit('update', { ...copyConfig(props.config), ...partial })
}

function patchExplorer(partial: Partial<CaseWorkbenchConfig['explorer']>): void {
  emit('update', {
    ...copyConfig(props.config),
    explorer: { ...props.config.explorer, ...partial },
  })
}

function toggleSearchField(key: string): void {
  const fields = [...props.config.searchFields]
  const index = fields.indexOf(key)
  if (index >= 0) fields.splice(index, 1)
  else fields.push(key)
  patch({ searchFields: fields })
}

function addPresetRule(): void {
  const first = presetFieldOptions.value[0]?.key ?? 'exec_status'
  patch({ presetRules: [...props.config.presetRules, { field: first, value: '' }] })
}

function updatePresetRule(index: number, prop: 'field' | 'value', value: string): void {
  const rules = props.config.presetRules.map((rule) => ({ ...rule }))
  if (!rules[index]) return
  rules[index][prop] = value
  if (prop === 'field') rules[index].value = ''
  patch({ presetRules: rules })
}

function removePresetRule(index: number): void {
  patch({ presetRules: props.config.presetRules.filter((_, cursor) => cursor !== index) })
}

function toggleColumn(key: string): void {
  patch({
    columns: props.config.columns.map((column) =>
      column.key === key ? { ...column, visible: !column.visible } : column,
    ),
  })
}

function pinColumn(key: string): void {
  patch({
    columns: props.config.columns.map((column) =>
      column.key === key ? { ...column, pinned: !column.pinned } : column,
    ),
  })
}

function reorderColumn(key: string, delta: number): void {
  patch({ columns: moveColumn(props.config.columns, key, delta) })
}

function startNewView(): void {
  const next = defaultWorkbenchConfig()
  next.columns = props.columnCatalog.map((descriptor) => ({
    key: descriptor.key,
    visible: descriptor.defaultVisible,
    pinned: descriptor.defaultPinned,
  }))
  next.searchFields = []
  name.value = '新建自定义视图'
  description.value = ''
  scope.value = 'PERSONAL'
  scopeChanged.value = false
  emit('new-view', next)
}

function onNameInput(event: Event): void {
  name.value = (event.target as HTMLInputElement).value
  emit('update-identity', { name: name.value })
}

function onDescriptionInput(event: Event): void {
  description.value = (event.target as HTMLInputElement).value
  emit('update-identity', { description: description.value.trim() || null })
}

function triggerImport(): void {
  importInput.value?.click()
}

async function onImportFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  try {
    const parsed = JSON.parse(await file.text()) as Record<string, unknown>
    emit('import-view', parsed, scope.value)
  } catch {
    emit('import-view', {}, scope.value)
  }
}

function save(forceCreate: boolean, makeDefault = false): void {
  // 无 case:update 权限的用户不能创建/更新团队视图；另存为时强制个人视图。
  const nextScope: CaseViewScope = canShareTeam.value ? scope.value : 'PERSONAL'
  const mustCreate =
    !canShareTeam.value && activeView.value?.scope === 'TEAM'
  emit('save', {
    name: name.value.trim() || '自定义视图',
    scope: nextScope,
    description: description.value.trim() || null,
    forceCreate: forceCreate || isCreatingNew.value || mustCreate,
    applyScope: scopeChanged.value,
    makeDefault,
  })
}

function onScopeChange(value: string): void {
  const next = value === 'TEAM' && canShareTeam.value ? 'TEAM' : 'PERSONAL'
  if (next !== scope.value) {
    scope.value = next
    scopeChanged.value = true
    emit('update-identity', { scope: next })
  }
}

function resetIdentity(): void {
  const view = activeView.value
  name.value = view?.name ?? '默认视图'
  description.value = view?.description ?? ''
  scope.value = canShareTeam.value ? (view?.scope ?? 'PERSONAL') : 'PERSONAL'
  scopeChanged.value = false
}

function discard(): void {
  emit('discard')
  resetIdentity()
}

function setAsDefault(): void {
  // 勾选了具体视图（或正在改草稿）时，保存/设为默认该视图；
  // 停留在系统默认且无改动时，清空个人默认指针，让进入页面即使用系统预设。
  if (isCreatingNew.value || props.dirty) {
    save(props.activeViewId === null || isCreatingNew.value, true)
    return
  }
  emit('set-default', props.activeViewId)
}
</script>

<template>
  <div v-if="modelValue" class="case-drawer-backdrop" @click.self="minimize">
    <aside
      ref="drawerRef"
      class="case-settings-drawer"
      role="dialog"
      aria-modal="true"
      aria-label="视图设置"
      tabindex="-1"
    >
      <header class="case-drawer__head">
        <div>
          <h3>
            视图设置
            <span v-if="dirty" class="case-pill is-warn">预览中（未保存）</span>
          </h3>
          <p class="case-drawer__sub">修改即时预览；收起抽屉可看全屏效果且草稿不丢失，保存后正式生效</p>
        </div>
        <button type="button" class="case-toolbar-btn case-toolbar-btn--amber" @click="minimize">
          收起看效果
        </button>
      </header>

      <div class="case-drawer__body">
        <div v-if="dirty" class="case-draft-banner">
          <span>正在预览未保存的视图调整。</span>
          <button type="button" class="case-toolbar-btn case-toolbar-btn--xs" @click="discard">
            放弃并还原
          </button>
        </div>

        <section>
          <div class="case-settings-title">
            <span>切换与管理视图</span>
            <button type="button" class="case-link-btn" @click="startNewView">＋ 新建视图</button>
          </div>
          <div class="case-view-picker">
            <div
              class="case-view-picker-row"
              :class="{ 'is-active': activeViewId === null }"
            >
              <button
                type="button"
                class="case-view-picker-row__main"
                @click="emit('select-system')"
              >
                <span class="case-view-picker-row__name">
                  默认视图（系统）
                  <span v-if="defaultViewId === null" class="case-pill is-brand">默认</span>
                </span>
                <span class="case-view-picker-row__meta">表格 · 编号/名称/负责人等 · 关键词搜索（分号分隔多词）</span>
              </button>
            </div>
            <div
              v-for="view in views"
              :key="view.id"
              class="case-view-picker-row"
              :class="{ 'is-active': activeViewId === view.id }"
            >
              <button
                type="button"
                class="case-view-picker-row__main"
                @click="emit('select-view', view)"
              >
                <span class="case-view-picker-row__name">
                  {{ view.name }}
                  <span v-if="view.id === defaultViewId" class="case-pill is-brand">默认</span>
                  <span v-if="view.scope === 'TEAM'" class="case-pill is-neutral">团队</span>
                  <span v-else class="case-pill is-neutral">个人</span>
                </span>
                <span class="case-view-picker-row__meta">
                  {{ view.config?.layout === 'CARD' ? '卡片墙' : view.config?.layout === 'SPLIT' ? '分栏' : '表格' }}
                </span>
              </button>
              <button
                v-if="view.scope === 'PERSONAL' || canUpdate"
                type="button"
                class="case-icon-btn"
                title="删除此视图"
                @click.stop="emit('delete-view', view.id)"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M4 7h16M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2m-9 0 1 13a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1l1-13" />
                </svg>
              </button>
            </div>
          </div>
          <div v-if="!views.length" class="case-explorer-hint">可保存布局、列、搜索条件与过滤规则为视图</div>
          <div class="case-settings-inline">
            <button
              v-if="activeViewId !== null"
              type="button"
              class="case-toolbar-btn case-toolbar-btn--xs"
              @click="emit('copy-view', activeViewId)"
            >
              复制视图
            </button>
            <button
              v-if="activeViewId !== null"
              type="button"
              class="case-toolbar-btn case-toolbar-btn--xs"
              @click="emit('export-view', activeViewId)"
            >
              导出 JSON
            </button>
            <button type="button" class="case-toolbar-btn case-toolbar-btn--xs" @click="triggerImport">
              导入 JSON
            </button>
            <input ref="importInput" type="file" accept=".json" class="hidden" @change="onImportFile" />
          </div>
        </section>

        <hr class="case-settings-divider" />

        <div class="case-form-grid">
          <label class="case-form-grid__full">
            当前配置视图名称
            <input class="input" :value="name" placeholder="例如：本周待排查失败用例" @input="onNameInput" />
          </label>
          <label>
            共享范围
            <select class="input" :value="scope" @change="onScopeChange(($event.target as HTMLSelectElement).value)">
              <SelectButton />
              <option value="PERSONAL">个人视图（仅自己）</option>
              <option value="TEAM" :disabled="!canShareTeam">团队共享视图</option>
            </select>
          </label>
          <label>
            默认排序
            <select
              class="input"
              :value="config.sortBy"
              @change="patch({ sortBy: ($event.target as HTMLSelectElement).value as CaseWorkbenchConfig['sortBy'] })"
            >
              <SelectButton />
              <option v-for="option in sortOptions" :key="option.value" :value="option.value">
                {{ option.label }}
              </option>
            </select>
          </label>
          <label>
            排序方向
            <select
              class="input"
              :value="config.sortDir"
              @change="patch({ sortDir: ($event.target as HTMLSelectElement).value === 'asc' ? 'asc' : 'desc' })"
            >
              <SelectButton />
              <option value="desc">降序</option>
              <option value="asc">升序</option>
            </select>
          </label>
          <label class="case-form-grid__full">
            视图说明（可选）
            <input class="input" :value="description" placeholder="说明该视图的使用场景" @input="onDescriptionInput" />
          </label>
        </div>

        <section>
          <div class="case-settings-title">1. 页面布局形态（即时预览）</div>
          <div class="case-layout-grid">
            <button
              v-for="option in layoutOptions"
              :key="option.value"
              type="button"
              class="case-layout-option"
              :class="{ 'is-active': config.layout === option.value }"
              @click="patch({ layout: option.value })"
            >
              <svg v-if="option.value === 'TABLE'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <rect x="3.5" y="4.5" width="17" height="15" rx="2" />
                <path d="M3.5 9.5h17M9.5 9.5v10" />
              </svg>
              <svg v-else-if="option.value === 'CARD'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <rect x="3.5" y="4.5" width="7" height="7" rx="1.6" />
                <rect x="13.5" y="4.5" width="7" height="7" rx="1.6" />
                <rect x="3.5" y="14.5" width="7" height="5" rx="1.6" />
                <rect x="13.5" y="14.5" width="7" height="5" rx="1.6" />
              </svg>
              <svg v-else viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <rect x="3.5" y="4.5" width="17" height="15" rx="2" />
                <path d="M12 4.5v15" />
              </svg>
              <span>{{ option.label }}</span>
            </button>
          </div>
        </section>

        <section>
          <div class="case-settings-title">2. 顶部搜索栏露出哪些条件（未勾选的日常不显示）</div>
          <div class="case-chip-picker">
            <button
              v-for="descriptor in filterCatalog"
              :key="descriptor.key"
              type="button"
              class="case-chip-pick"
              :class="{ 'is-on': config.searchFields.includes(descriptor.key) }"
              @click="toggleSearchField(descriptor.key)"
            >
              <svg v-if="config.searchFields.includes(descriptor.key)" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="m5 12 4 4L19 6" />
              </svg>
              <svg v-else viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M12 5v14M5 12h14" />
              </svg>
              {{ descriptor.label }}
            </button>
          </div>
        </section>

        <section>
          <div class="case-settings-title">3. 视图默认过滤规则（切到此视图自动筛选）</div>
          <div class="case-preset-list">
            <div
              v-for="(rule, index) in config.presetRules"
              :key="`${rule.field}-${index}`"
              class="case-preset-row"
            >
              <select
                class="input"
                :value="rule.field"
                @change="updatePresetRule(index, 'field', ($event.target as HTMLSelectElement).value)"
              >
                <SelectButton />
                <option v-for="option in presetFieldOptions" :key="option.key" :value="option.key">
                  {{ option.label }}
                </option>
              </select>
              <select
                v-if="presetFieldOptions.find((item) => item.key === rule.field)?.options"
                class="input"
                :value="rule.value"
                @change="updatePresetRule(index, 'value', ($event.target as HTMLSelectElement).value)"
              >
                <SelectButton />
                <option
                  v-for="option in presetFieldOptions.find((item) => item.key === rule.field)?.options ?? []"
                  :key="option.value"
                  :value="option.value"
                >
                  {{ option.label }}
                </option>
              </select>
              <input
                v-else
                class="input"
                :value="rule.value"
                placeholder="输入条件值"
                @input="updatePresetRule(index, 'value', ($event.target as HTMLInputElement).value)"
              />
              <button type="button" class="case-icon-btn" title="删除该条件" @click="removePresetRule(index)">
                ×
              </button>
            </div>
            <div v-if="!config.presetRules.length" class="case-explorer-hint">
              当前无视图绑定默认条件（展示全量资产，可在上方配置日常露出哪些搜索框）
            </div>
          </div>
          <button type="button" class="case-toolbar-btn case-toolbar-btn--xs" style="margin-top: 6px" @click="addPresetRule">
            ＋ 添加默认过滤条件
          </button>
        </section>

        <section>
          <div class="case-settings-title">4. 左侧「分类与标签」导航栏配置</div>
          <div class="case-toggle-card">
            <label class="case-toggle-row">
              <span>在界面左侧显示分类与标签导航栏</span>
              <input
                type="checkbox"
                :checked="config.explorer.visible"
                @change="patchExplorer({ visible: ($event.target as HTMLInputElement).checked })"
              />
            </label>
            <label class="case-toggle-row" :class="{ 'is-disabled': !config.explorer.visible }">
              <span style="padding-left: 14px">↳ 上半区聚合维度</span>
              <select
                class="input"
                :value="config.explorer.facetField"
                :disabled="!config.explorer.visible"
                @change="patchExplorer({ facetField: ($event.target as HTMLSelectElement).value })"
              >
                <SelectButton />
                <option v-for="option in facetOptions" :key="option.value" :value="option.value">
                  {{ option.label }}
                </option>
              </select>
            </label>
            <label class="case-toggle-row" :class="{ 'is-disabled': !config.explorer.visible }">
              <span style="padding-left: 14px">↳ 显示「标签筛选 (Tags)」</span>
              <input
                type="checkbox"
                :checked="config.explorer.showTags"
                :disabled="!config.explorer.visible"
                @change="patchExplorer({ showTags: ($event.target as HTMLInputElement).checked })"
              />
            </label>
          </div>
        </section>

        <section>
          <div class="case-settings-title">5. 行密度与分组</div>
          <div class="case-form-grid">
            <label>
              表格行高密度
              <select
                class="input"
                :value="config.density"
                @change="patch({ density: ($event.target as HTMLSelectElement).value as CaseWorkbenchConfig['density'] })"
              >
                <SelectButton />
                <option v-for="option in densityOptions" :key="option.value" :value="option.value">
                  {{ option.label }}
                </option>
              </select>
            </label>
            <label>
              分组依据
              <select
                class="input"
                :value="config.groupBy"
                @change="patch({ groupBy: ($event.target as HTMLSelectElement).value })"
              >
                <SelectButton />
                <option v-for="option in groupOptions" :key="option.value" :value="option.value">
                  {{ option.label }}
                </option>
              </select>
            </label>
          </div>
        </section>

        <section>
          <div class="case-settings-title">
            <span>6. 展示的列字段与顺序</span>
            <button type="button" class="case-link-btn" @click="emit('open-fields')">＋ 管理字段定义</button>
          </div>
          <div class="case-column-list">
            <div v-for="(column, index) in columnItems" :key="column.key" class="case-column-item">
              <label>
                <input
                  type="checkbox"
                  :checked="column.visible"
                  @change="toggleColumn(column.key)"
                />
                <span>{{ column.label }}</span>
                <span v-if="!column.system" class="case-pill is-brand">自定义</span>
              </label>
              <button
                type="button"
                class="case-icon-btn"
                :class="{ 'is-on': column.pinned }"
                title="固定列"
                @click="pinColumn(column.key)"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M12 17v5M9 3h6l-1 6 3.5 3.5H6.5L10 9 9 3Z" />
                </svg>
              </button>
              <button type="button" class="case-icon-btn" title="上移" :disabled="index === 0" @click="reorderColumn(column.key, -1)">
                ↑
              </button>
              <button type="button" class="case-icon-btn" title="下移" :disabled="index === columnItems.length - 1" @click="reorderColumn(column.key, 1)">
                ↓
              </button>
            </div>
          </div>
        </section>
      </div>

      <footer class="case-settings-foot">
        <div class="case-settings-foot__left">
          <button type="button" class="case-toolbar-btn case-toolbar-btn--xs" @click="discard">
            放弃修改
          </button>
          <button
            type="button"
            class="case-toolbar-btn case-toolbar-btn--xs"
            :disabled="activeViewId === null && !dirty && defaultViewId === null"
            :title="activeViewId === null && !dirty && defaultViewId === null ? '当前已是系统默认视图' : ''"
            @click="setAsDefault"
          >
            {{ activeViewId === null && !dirty ? '恢复系统默认' : '设为默认' }}
          </button>
        </div>
        <div class="case-settings-foot__right">
          <button type="button" class="case-toolbar-btn" :disabled="saving" @click="save(true)">
            另存为新视图
          </button>
          <button type="button" class="case-toolbar-btn case-toolbar-btn--primary" :disabled="saving" @click="save(activeViewId === null || isCreatingNew)">
            保存并生效
          </button>
        </div>
      </footer>
    </aside>
  </div>
</template>
