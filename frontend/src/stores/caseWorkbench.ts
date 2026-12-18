import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

import { caseWorkbenchApi } from '../api/caseWorkbench'
import type {
  CaseFieldDefinition,
  CaseSavedView,
  CaseSavedViewPayload,
  CaseViewScope,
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

export interface CaseDraftIdentity {
  name: string
  description: string | null
  scope: CaseViewScope
}

interface PersistedDraft {
  config: CaseWorkbenchConfig
  identity?: CaseDraftIdentity
  activeViewId: number | null
  creatingNewView?: boolean
  savedAt: number
}

const DEFAULT_IDENTITY: CaseDraftIdentity = {
  name: '默认视图',
  description: null,
  scope: 'PERSONAL',
}

export const useCaseWorkbenchStore = defineStore('caseWorkbench', () => {
  const scopeKey = ref(workbenchStorageKey(null, null))
  const config = ref<CaseWorkbenchConfig>(defaultWorkbenchConfig())
  const draftConfig = ref<CaseWorkbenchConfig | null>(null)
  const draftIdentity = ref<CaseDraftIdentity | null>(null)
  const creatingNewView = ref(false)
  const fields = ref<CaseFieldDefinition[]>([])
  const fieldsLoaded = ref(false)
  const views = ref<CaseSavedView[]>([])
  const defaultViewId = ref<number | null>(null)
  const activeViewId = ref<number | null>(null)
  const loadingMeta = ref(false)
  const restoredDraft = ref(false)
  let metaSeq = 0

  const columnCatalog = computed(() => buildColumnCatalog(fields.value))
  const filterCatalog = computed(() => buildFilterCatalog(fields.value))

  /** 列 / 分组 / facet / 搜索 / 预置规则统一对齐当前项目字段目录。 */
  function reconcileConfigRefs(config: CaseWorkbenchConfig): CaseWorkbenchConfig {
    const next = reconcileColumns(config, columnCatalog.value)
    const columnKeys = new Set(columnCatalog.value.map((item) => item.key))
    const filterKeys = new Set(filterCatalog.value.map((item) => item.key))
    return {
      ...next,
      groupBy:
        next.groupBy && !columnKeys.has(next.groupBy) ? '' : next.groupBy,
      explorer: {
        ...next.explorer,
        facetField: columnKeys.has(next.explorer.facetField)
          ? next.explorer.facetField
          : defaultWorkbenchConfig().explorer.facetField,
      },
      searchFields: next.searchFields.filter((key) => filterKeys.has(key)),
      presetRules: next.presetRules.filter((rule) => filterKeys.has(rule.field)),
    }
  }

  const effectiveConfig = computed<CaseWorkbenchConfig>(
    () => draftConfig.value ?? config.value,
  )
  const committedIdentity = computed<CaseDraftIdentity>(() => {
    const view = views.value.find((item) => item.id === activeViewId.value)
    if (!view) return { ...DEFAULT_IDENTITY }
    return {
      name: view.name,
      description: view.description ?? null,
      scope: view.scope,
    }
  })
  const effectiveIdentity = computed<CaseDraftIdentity>(
    () => draftIdentity.value ?? committedIdentity.value,
  )
  const committedSnapshot = computed(() => serializeWorkbenchConfig(config.value))
  const draftDirty = computed(() => {
    if (creatingNewView.value) return true
    if (!draftConfig.value && !draftIdentity.value) return false
    if (
      draftConfig.value &&
      isWorkbenchDirty(draftConfig.value, committedSnapshot.value)
    ) {
      return true
    }
    if (draftIdentity.value) {
      const committed = committedIdentity.value
      return (
        draftIdentity.value.name !== committed.name ||
        (draftIdentity.value.description ?? null) !== (committed.description ?? null) ||
        draftIdentity.value.scope !== committed.scope
      )
    }
    return false
  })

  function clearPersistedDraft(): void {
    try {
      localStorage.removeItem(scopeKey.value)
    } catch {
      // 浏览器禁用存储时保持内存态即可
    }
  }

  function persistDraft(): void {
    if (!draftConfig.value && !draftIdentity.value && !creatingNewView.value) return
    if (!draftDirty.value) return
    try {
      const payload: PersistedDraft = {
        config: copyConfig(draftConfig.value ?? effectiveConfig.value),
        identity: copyConfig(effectiveIdentity.value),
        activeViewId: activeViewId.value,
        creatingNewView: creatingNewView.value,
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
      // 此时字段目录尚未加载，不能立即 reconcile，否则草稿里的
      // custom:<key> 列会被当作未知列删除（P1-09）。
      draftConfig.value = sanitizeWorkbenchConfig(parsed.config)
      if (parsed.identity) {
        draftIdentity.value = {
          name: String(parsed.identity.name || DEFAULT_IDENTITY.name),
          description: parsed.identity.description ?? null,
          scope: parsed.identity.scope === 'TEAM' ? 'TEAM' : 'PERSONAL',
        }
      }
      creatingNewView.value = parsed.creatingNewView === true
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
    draftIdentity.value = null
    creatingNewView.value = false
    fields.value = []
    fieldsLoaded.value = false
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
      fieldsLoaded.value = true
      views.value = viewRows
      defaultViewId.value = defaultView.view_id ?? null

      // 草稿来自上次未保存预览：先恢复其提交基线，再保留草稿。
      if (draftConfig.value && activeViewId.value !== null) {
        const baseView = viewRows.find((view) => view.id === activeViewId.value)
        if (baseView) {
          config.value = reconcileConfigRefs(
            sanitizeWorkbenchConfig(baseView.config as Partial<CaseWorkbenchConfig>),
          )
        } else {
          activeViewId.value = null
        }
      }
      config.value = reconcileConfigRefs(
        sanitizeWorkbenchConfig(config.value),
      )
      if (draftConfig.value) {
        draftConfig.value = reconcileConfigRefs(
          sanitizeWorkbenchConfig(draftConfig.value),
        )
      }

      const target =
        viewRows.find((view) => view.id === defaultViewId.value) ??
        viewRows.find((view) => view.is_default)
      if (
        options.applyDefault &&
        target &&
        activeViewId.value === null &&
        !draftConfig.value &&
        !draftIdentity.value &&
        !creatingNewView.value
      ) {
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
    config.value = reconcileConfigRefs(
      sanitizeWorkbenchConfig(view.config as Partial<CaseWorkbenchConfig>),
    )
    activeViewId.value = view.id
    draftConfig.value = null
    draftIdentity.value = null
    creatingNewView.value = false
    clearPersistedDraft()
  }

  function applySystemDefault(): void {
    config.value = reconcileConfigRefs(defaultWorkbenchConfig())
    activeViewId.value = null
    draftConfig.value = null
    draftIdentity.value = null
    creatingNewView.value = false
    clearPersistedDraft()
  }

  function beginDraft(): CaseWorkbenchConfig {
    if (!draftConfig.value) {
      draftConfig.value = copyConfig(effectiveConfig.value)
    }
    if (!draftIdentity.value) {
      draftIdentity.value = copyConfig(effectiveIdentity.value)
    }
    return draftConfig.value
  }

  /** 显式进入“新建视图”模式：保存时强制 create，绝不覆盖当前视图（P0-01）。 */
  function startNewView(next: CaseWorkbenchConfig): void {
    creatingNewView.value = true
    restoredDraft.value = false
    draftConfig.value = copyConfig(next)
    draftIdentity.value = {
      name: '新建自定义视图',
      description: null,
      scope: 'PERSONAL',
    }
    persistDraft()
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

  function setDraftIdentity(patch: Partial<CaseDraftIdentity>): void {
    const base = draftIdentity.value ?? copyConfig(effectiveIdentity.value)
    draftIdentity.value = { ...base, ...patch }
    persistDraft()
  }

  /** 收起抽屉只隐藏 UI，草稿与预览继续保留。 */
  function minimizeDraft(): void {
    persistDraft()
  }

  function discardDraft(): void {
    draftConfig.value = null
    draftIdentity.value = null
    creatingNewView.value = false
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
    const updating =
      activeViewId.value !== null &&
      !payload.forceCreate &&
      !creatingNewView.value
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
    draftIdentity.value = null
    creatingNewView.value = false
    restoredDraft.value = false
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
      // 删除当前视图后回退系统默认，避免页头显示默认视图但主区域仍是旧配置。
      applySystemDefault()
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
    draftIdentity.value = null
    creatingNewView.value = false
    activeViewId.value = null
    clearPersistedDraft()
  }

  return {
    config,
    draftConfig,
    draftIdentity,
    creatingNewView,
    effectiveConfig,
    effectiveIdentity,
    committedIdentity,
    fields,
    fieldsLoaded,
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
    startNewView,
    patchDraft,
    setDraft,
    setDraftIdentity,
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
