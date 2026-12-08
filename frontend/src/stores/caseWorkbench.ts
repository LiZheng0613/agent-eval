import { computed, reactive, ref, watch } from 'vue'
import { defineStore } from 'pinia'

import { caseWorkbenchApi } from '../api/caseWorkbench'
import type {
  CaseCategory,
  CaseColumnConfig,
  CaseFieldDefinition,
  CaseLayout,
  CaseSavedView,
  CaseWorkbenchConfig,
} from '../types'
import {
  WORKBENCH_STORAGE_KEY,
  buildColumnCatalog,
  clampSidebarWidth,
  defaultWorkbenchConfig,
  isWorkbenchDirty,
  moveColumn,
  serializeWorkbenchConfig,
} from '../utils/caseWorkbench'

function loadPersisted(): CaseWorkbenchConfig {
  const base = defaultWorkbenchConfig()
  try {
    const raw = localStorage.getItem(WORKBENCH_STORAGE_KEY)
    if (!raw) return base
    const parsed = JSON.parse(raw) as Partial<CaseWorkbenchConfig>
    return {
      ...base,
      ...parsed,
      filters: { ...base.filters, ...(parsed.filters ?? {}) },
      columns: Array.isArray(parsed.columns) && parsed.columns.length ? parsed.columns : base.columns,
    }
  } catch {
    return base
  }
}

export const useCaseWorkbenchStore = defineStore('caseWorkbench', () => {
  const config = reactive<CaseWorkbenchConfig>(loadPersisted())
  const categories = ref<CaseCategory[]>([])
  const fields = ref<CaseFieldDefinition[]>([])
  const views = ref<CaseSavedView[]>([])
  const defaultViewId = ref<number | null>(null)
  const activeViewId = ref<number | null>(null)
  const savedSnapshot = ref<string | null>(null)
  const loadingMeta = ref(false)
  const dirty = computed(() => isWorkbenchDirty(config, savedSnapshot.value))

  function persist(): void {
    try {
      localStorage.setItem(WORKBENCH_STORAGE_KEY, JSON.stringify(config))
    } catch {
      // 浏览器禁用存储时保持内存态即可
    }
  }

  watch(config, persist, { deep: true })

  function categoryTree(): Array<CaseCategory & { children: Array<CaseCategory & { children: unknown[] }> }> {
    const nodes = new Map<number, CaseCategory & { children: Array<CaseCategory & { children: unknown[] }> }>()
    for (const category of categories.value) {
      nodes.set(category.id, { ...category, children: [] })
    }
    const roots: Array<CaseCategory & { children: Array<CaseCategory & { children: unknown[] }> }> = []
    for (const node of nodes.values()) {
      if (node.parent_id && nodes.has(node.parent_id)) {
        nodes.get(node.parent_id)!.children.push(node)
      } else {
        roots.push(node)
      }
    }
    return roots
  }

  function columnCatalog(): CaseColumnConfig[] {
    const catalog = buildColumnCatalog(fields.value)
    const persisted = new Map(config.columns.map((column) => [column.key, column]))
    const ordered = config.columns
      .map((column) => {
        const fresh = catalog.find((item) => item.key === column.key)
        return fresh ? { ...fresh, ...persisted.get(column.key) } : null
      })
      .filter((item): item is CaseColumnConfig => item !== null)
    for (const column of catalog) {
      if (!ordered.some((item) => item.key === column.key)) ordered.push(column)
    }
    return ordered
  }

  async function loadMeta(): Promise<void> {
    loadingMeta.value = true
    try {
      const [categoryRows, fieldRows, viewRows, defaultView] = await Promise.all([
        caseWorkbenchApi.categories(),
        caseWorkbenchApi.fields(),
        caseWorkbenchApi.views(),
        caseWorkbenchApi.defaultView().catch(() => ({ view_id: null })),
      ])
      categories.value = categoryRows
      fields.value = fieldRows
      views.value = viewRows
      defaultViewId.value = defaultView.view_id ?? null
      const target =
        viewRows.find((view) => view.id === defaultViewId.value) ??
        viewRows.find((view) => view.is_default)
      if (target && !activeViewId.value) applyView(target)
      config.columns = columnCatalog()
    } finally {
      loadingMeta.value = false
    }
  }

  function applyView(view: CaseSavedView): void {
    const incoming = view.config as Partial<CaseWorkbenchConfig>
    const base = defaultWorkbenchConfig()
    if (incoming.filters) config.filters = { ...base.filters, ...incoming.filters }
    if (incoming.sortBy) config.sortBy = incoming.sortBy
    if (incoming.sortDir) config.sortDir = incoming.sortDir
    if (incoming.layout) config.layout = incoming.layout
    if (incoming.density) config.density = incoming.density
    if (incoming.groupBy !== undefined) config.groupBy = incoming.groupBy
    if (Array.isArray(incoming.columns) && incoming.columns.length) {
      config.columns = incoming.columns
    }
    if (typeof incoming.sidebarVisible === 'boolean') config.sidebarVisible = incoming.sidebarVisible
    if (typeof incoming.sidebarWidth === 'number') config.sidebarWidth = clampSidebarWidth(incoming.sidebarWidth)
    activeViewId.value = view.id
    savedSnapshot.value = serializeWorkbenchConfig(config)
  }

  async function saveView(payload: {
    name: string
    scope: 'PERSONAL' | 'TEAM'
    description?: string | null
  }): Promise<CaseSavedView> {
    const body = {
      name: payload.name,
      scope: payload.scope,
      description: payload.description ?? null,
      config: serializeWorkbenchConfig(config) ? JSON.parse(serializeWorkbenchConfig(config)) : {},
    }
    const view = activeViewId.value
      ? await caseWorkbenchApi.updateView(activeViewId.value, body)
      : await caseWorkbenchApi.createView(body)
    activeViewId.value = view.id
    savedSnapshot.value = serializeWorkbenchConfig(config)
    views.value = await caseWorkbenchApi.views()
    return view
  }

  async function copyView(viewId: number): Promise<void> {
    await caseWorkbenchApi.copyView(viewId)
    views.value = await caseWorkbenchApi.views()
  }

  async function deleteView(viewId: number): Promise<void> {
    await caseWorkbenchApi.deleteView(viewId)
    views.value = await caseWorkbenchApi.views()
    if (activeViewId.value === viewId) activeViewId.value = null
  }

  async function setDefaultView(viewId: number | null): Promise<void> {
    await caseWorkbenchApi.setDefaultView(viewId)
    defaultViewId.value = viewId
    views.value = await caseWorkbenchApi.views()
  }

  async function importView(payload: Record<string, unknown>, scope: 'PERSONAL' | 'TEAM' = 'PERSONAL'): Promise<void> {
    await caseWorkbenchApi.importView(payload, scope)
    views.value = await caseWorkbenchApi.views()
  }

  function selectCategory(categoryId: number | null, uncategorized = false): void {
    config.filters.categoryId = categoryId
    config.filters.uncategorized = uncategorized
  }

  function setLayout(layout: CaseLayout): void {
    config.layout = layout
    if (layout !== 'TABLE') config.sidebarVisible = false
  }

  function toggleColumn(key: string): void {
    const column = config.columns.find((item) => item.key === key)
    if (column) column.visible = !column.visible
  }

  function pinColumn(key: string): void {
    const column = config.columns.find((item) => item.key === key)
    if (column) column.pinned = !column.pinned
  }

  function reorderColumn(key: string, delta: number): void {
    config.columns = moveColumn(columnCatalog(), key, delta)
  }

  function setSidebarWidth(width: number): void {
    config.sidebarWidth = clampSidebarWidth(width)
  }

  function markSaved(): void {
    savedSnapshot.value = serializeWorkbenchConfig(config)
  }

  function reset(): void {
    Object.assign(config, defaultWorkbenchConfig())
    activeViewId.value = null
    savedSnapshot.value = null
  }

  return {
    config,
    categories,
    fields,
    views,
    defaultViewId,
    activeViewId,
    loadingMeta,
    dirty,
    categoryTree,
    columnCatalog,
    loadMeta,
    applyView,
    saveView,
    copyView,
    deleteView,
    setDefaultView,
    importView,
    selectCategory,
    setLayout,
    toggleColumn,
    pinColumn,
    reorderColumn,
    setSidebarWidth,
    markSaved,
    reset,
  }
})