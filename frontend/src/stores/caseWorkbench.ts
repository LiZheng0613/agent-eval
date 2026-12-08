import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

import { caseWorkbenchApi } from '../api/caseWorkbench'
import type {
  CaseFieldDefinition,
  CaseSavedView,
  CaseSavedViewPayload,
  CaseWorkbenchConfig,
} from '../types'
import {
  buildColumnCatalog,
  buildFilterCatalog,
  copyConfig,
  defaultWorkbenchConfig,
  isWorkbenchDirty,
  reconcileColumns,
  sanitizeWorkbenchConfig,
  serializeWorkbenchConfig,
  workbenchStorageKey,
} from '../utils/caseWorkbench'

interface PersistedDraft {
  config: CaseWorkbenchConfig
  activeViewId: number | null
  savedAt: number
}

export const useCaseWorkbenchStore = defineStore('caseWorkbench', () => {
  const scopeKey = ref(workbenchStorageKey(null, null))
  const config = ref<CaseWorkbenchConfig>(defaultWorkbenchConfig())
  const draftConfig = ref<CaseWorkbenchConfig | null>(null)
  const fields = ref<CaseFieldDefinition[]>([])
  const views = ref<CaseSavedView[]>([])
  const defaultViewId = ref<number | null>(null)
  const activeViewId = ref<number | null>(null)
  const loadingMeta = ref(false)
  const restoredDraft = ref(false)
  let metaSeq = 0

  const columnCatalog = computed(() => buildColumnCatalog(fields.value))
  const filterCatalog = computed(() => buildFilterCatalog(fields.value))
  const effectiveConfig = computed<CaseWorkbenchConfig>(
    () => draftConfig.value ?? config.value,
  )
  const committedSnapshot = computed(() => serializeWorkbenchConfig(config.value))
  const draftDirty = computed(() => {
    if (!draftConfig.value) return false
    return isWorkbenchDirty(draftConfig.value, committedSnapshot.value)
  })

  function clearPersistedDraft(): void {
    try {
      localStorage.removeItem(scopeKey.value)
    } catch {
      // 浏览器禁用存储时保持内存态即可
    }
  }

  function persistDraft(): void {
    if (!draftConfig.value || !draftDirty.value) return
    try {
      const payload: PersistedDraft = {
        config: copyConfig(draftConfig.value),
        activeViewId: activeViewId.value,
        savedAt: Date.now(),
      }
      localStorage.setItem(scopeKey.value, JSON.stringify(payload))
    } catch {
      // 忽略配额 / 隐私模式错误
    }
  }

  function restoreDraft(): void {
    try {
      const raw = localStorage.getItem(scopeKey.value)
      if (!raw) return
      const parsed = JSON.parse(raw) as Partial<PersistedDraft>
      if (!parsed.config) return
      draftConfig.value = reconcileColumns(
        sanitizeWorkbenchConfig(parsed.config),
        columnCatalog.value,
      )
      activeViewId.value =
        typeof parsed.activeViewId === 'number' ? parsed.activeViewId : null
      restoredDraft.value = true
    } catch {
      clearPersistedDraft()
    }
  }

  /** 切换项目 / 用户时加载对应命名空间，避免跨项目串草稿与视图。 */
  function initScope(
    projectId: number | string | null | undefined,
    userId: number | string | null | undefined,
  ): boolean {
    const nextKey = workbenchStorageKey(projectId, userId)
    if (nextKey === scopeKey.value) return false
    scopeKey.value = nextKey
    config.value = defaultWorkbenchConfig()
    draftConfig.value = null
    fields.value = []
    views.value = []
    defaultViewId.value = null
    activeViewId.value = null
    restoredDraft.value = false
    loadingMeta.value = false
    metaSeq += 1
    restoreDraft()
    return true
  }

  async function loadMeta(options: { applyDefault?: boolean } = {}): Promise<void> {
    const token = ++metaSeq
    loadingMeta.value = true
    try {
      const [fieldRows, viewRows, defaultView] = await Promise.all([
        caseWorkbenchApi.fields(),
        caseWorkbenchApi.views(),
        caseWorkbenchApi.defaultView().catch(() => ({ view_id: null })),
      ])
      // 切换项目 / 用户后，旧作用域的晚到响应必须直接丢弃。
      if (token !== metaSeq) return
      fields.value = fieldRows
      views.value = viewRows
      defaultViewId.value = defaultView.view_id ?? null

      // 草稿来自上次未保存预览：先恢复其提交基线，再保留草稿。
      if (draftConfig.value && activeViewId.value !== null) {
        const baseView = viewRows.find((view) => view.id === activeViewId.value)
        if (baseView) {
          config.value = reconcileColumns(
            sanitizeWorkbenchConfig(baseView.config as Partial<CaseWorkbenchConfig>),
            columnCatalog.value,
          )
        } else {
          activeViewId.value = null
        }
      }
      config.value = reconcileColumns(
        sanitizeWorkbenchConfig(config.value),
        columnCatalog.value,
      )
      if (draftConfig.value) {
        draftConfig.value = reconcileColumns(
          sanitizeWorkbenchConfig(draftConfig.value),
          columnCatalog.value,
        )
      }

      const target =
        viewRows.find((view) => view.id === defaultViewId.value) ??
        viewRows.find((view) => view.is_default)
      if (options.applyDefault && target && activeViewId.value === null && !draftConfig.value) {
        applyView(target)
      }
    } finally {
      if (token === metaSeq) loadingMeta.value = false
    }
  }

  async function refreshViews(): Promise<void> {
    views.value = await caseWorkbenchApi.views()
  }

  function applyView(view: CaseSavedView): void {
    config.value = reconcileColumns(
      sanitizeWorkbenchConfig(view.config as Partial<CaseWorkbenchConfig>),
      columnCatalog.value,
    )
    activeViewId.value = view.id
    draftConfig.value = null
    clearPersistedDraft()
  }

  function applySystemDefault(): void {
    config.value = reconcileColumns(defaultWorkbenchConfig(), columnCatalog.value)
    activeViewId.value = null
    draftConfig.value = null
    clearPersistedDraft()
  }

  function beginDraft(): CaseWorkbenchConfig {
    if (!draftConfig.value) {
      draftConfig.value = copyConfig(effectiveConfig.value)
    }
    return draftConfig.value
  }

  function patchDraft(patch: Partial<CaseWorkbenchConfig>): void {
    if (!draftConfig.value) draftConfig.value = copyConfig(effectiveConfig.value)
    draftConfig.value = { ...draftConfig.value, ...patch }
    persistDraft()
  }

  function setDraft(next: CaseWorkbenchConfig): void {
    draftConfig.value = next
    persistDraft()
  }

  /** 收起抽屉只隐藏 UI，草稿与预览继续保留。 */
  function minimizeDraft(): void {
    persistDraft()
  }

  function discardDraft(): void {
    draftConfig.value = null
    restoredDraft.value = false
    clearPersistedDraft()
  }

  async function saveDraft(payload: {
    name: string
    scope: 'PERSONAL' | 'TEAM'
    description?: string | null
    forceCreate?: boolean
    applyScope?: boolean
  }): Promise<CaseSavedView> {
    const nextConfig = copyConfig(draftConfig.value ?? effectiveConfig.value)
    const updating = activeViewId.value !== null && !payload.forceCreate
    const body: Record<string, unknown> = {
      name: payload.name.trim() || '自定义视图',
      description: payload.description ?? null,
      config: JSON.parse(serializeWorkbenchConfig(nextConfig)) as Record<string, unknown>,
    }
    // 更新已有视图时，只有用户显式改动共享范围才发送 scope，
    // 避免把 TEAM 视图静默降级为 PERSONAL。
    if (!updating || payload.applyScope) body.scope = payload.scope
    if (updating && payload.applyScope) body.allow_scope_change = true
    const view = updating
      ? await caseWorkbenchApi.updateView(
          activeViewId.value as number,
          body as Parameters<typeof caseWorkbenchApi.updateView>[1],
        )
      : await caseWorkbenchApi.createView(
          body as unknown as CaseSavedViewPayload,
        )
    config.value = nextConfig
    activeViewId.value = view.id
    draftConfig.value = null
    clearPersistedDraft()
    await refreshViews()
    return view
  }

  async function copyView(viewId: number): Promise<void> {
    await caseWorkbenchApi.copyView(viewId)
    await refreshViews()
  }

  async function deleteView(viewId: number): Promise<void> {
    await caseWorkbenchApi.deleteView(viewId)
    await refreshViews()
    if (activeViewId.value === viewId) {
      activeViewId.value = null
      draftConfig.value = null
      clearPersistedDraft()
    }
    if (defaultViewId.value === viewId) defaultViewId.value = null
  }

  async function setDefaultView(viewId: number | null): Promise<void> {
    await caseWorkbenchApi.setDefaultView(viewId)
    defaultViewId.value = viewId
    await refreshViews()
  }

  async function importView(
    payload: Record<string, unknown>,
    scope: 'PERSONAL' | 'TEAM' = 'PERSONAL',
  ): Promise<void> {
    await caseWorkbenchApi.importView(payload, scope)
    await refreshViews()
  }

  function reset(): void {
    config.value = defaultWorkbenchConfig()
    draftConfig.value = null
    activeViewId.value = null
    clearPersistedDraft()
  }

  return {
    config,
    draftConfig,
    effectiveConfig,
    fields,
    views,
    defaultViewId,
    activeViewId,
    loadingMeta,
    draftDirty,
    restoredDraft,
    columnCatalog,
    filterCatalog,
    initScope,
    loadMeta,
    refreshViews,
    applyView,
    applySystemDefault,
    beginDraft,
    patchDraft,
    setDraft,
    minimizeDraft,
    discardDraft,
    saveDraft,
    copyView,
    deleteView,
    setDefaultView,
    importView,
    reset,
  }
})
