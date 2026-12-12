/**
 * 执行级翻看队列的运行时：读取/定位快照、按页加载、范围切换与相邻项计算。
 *
 * 只依赖现有 `GET /tasks/{id}/executions`，不改变后端排序与筛选语义。
 */
import { computed, ref } from 'vue'
import { api } from '../api'
import {
  DEFAULT_EXECUTION_QUEUE_QUERY,
  DEFAULT_TRIAGE_QUEUE_QUERY,
  buildExecutionQueueRouteQuery,
  buildTriageProcessingQuery,
  createExecutionQueueSnapshot,
  executionQueueApiQuery,
  executionQueuePageCount,
  executionQueuePosition,
  executionQueueQuerySignature,
  findExecutionQueuePlacement,
  isFailedExecution,
  loadedExecutionQueuePageCount,
  mergeExecutionQueuePage,
  readExecutionQueueSnapshot,
  replaceExecutionQueueRow,
  saveExecutionQueueSnapshot,
  scopedExecutionQueuePlacements,
  setExecutionQueueFocus,
  triageItemToExecutionQueueRow,
  triageQueueApiQuery,
  FAILED_EXECUTION_STATUSES,
} from '../utils/executionQueue'
import type {
  ExecutionQueueQuery,
  ExecutionQueueRow,
  ExecutionQueueRowSource,
  ExecutionQueueScope,
  ExecutionQueueSnapshot,
  ExecutionQueueSource,
  TriageQueueQuery,
  TriageQueueView,
} from '../utils/executionQueue'

/** 队列预载上限：避免大任务打开详情时瞬间打满请求；抽屉可继续「加载更多」。 */
const MAX_PRELOAD_PAGES = 10

export interface AttachExecutionQueueOptions {
  source?: ExecutionQueueSource
  projectId: number
  taskId: number
  taskCode?: string
  focusId: number
  pageHint: number
  pageSize: number
  query?: ExecutionQueueQuery
  triageQuery?: TriageQueueQuery | null
  triageView?: TriageQueueView | null
  scope?: ExecutionQueueScope
  failedTotal?: number | null
}

export function useExecutionQueue() {
  const snapshot = ref<ExecutionQueueSnapshot | null>(null)
  const scope = ref<ExecutionQueueScope>('all')
  const failedTotal = ref<number | null>(null)
  const locating = ref(false)
  const unlocated = ref(false)
  const loadingDir = ref<'prev' | 'next' | null>(null)
  const loadingMore = ref(false)
  const errorMessage = ref('')
  const revision = ref(0)

  let context: {
    source: ExecutionQueueSource
    projectId: number
    taskId: number
    taskCode: string
    pageSize: number
    query: ExecutionQueueQuery
    triageQuery: TriageQueueQuery | null
    triageView: TriageQueueView | null
  } | null = null
  let attachToken = 0
  let failedTotalRequest: Promise<void> | null = null

  const attached = computed(() => Boolean(snapshot.value))

  function bump(): void {
    revision.value += 1
  }

  function persist(): void {
    if (!snapshot.value) return
    saveExecutionQueueSnapshot(snapshot.value)
  }

  function applySnapshot(next: ExecutionQueueSnapshot | null): void {
    snapshot.value = next
    if (next) {
      failedTotal.value = next.failedTotal ?? failedTotal.value
      persist()
    }
    bump()
  }

  async function loadPage(page: number): Promise<ExecutionQueueSnapshot | null> {
    if (!context || !snapshot.value) return null
    const token = attachToken
    if (context.source === 'triage') {
      const data = await api.tasks.triageItems(context.taskId, {
        ...triageQueueApiQuery(context.triageQuery ?? DEFAULT_TRIAGE_QUEUE_QUERY),
        page,
        page_size: context.pageSize,
      })
      if (token !== attachToken) return null
      if (!snapshot.value) return null
      const rows = data.items.map(triageItemToExecutionQueueRow)
      const next = mergeExecutionQueuePage(snapshot.value, page, rows, data.total)
      applySnapshot(next)
      return next
    }
    const data = await api.tasks.executions(context.taskId, {
      ...executionQueueApiQuery(context.query),
      page,
      page_size: context.pageSize,
    })
    if (token !== attachToken) return null
    if (!snapshot.value) return null
    const next = mergeExecutionQueuePage(snapshot.value, page, data.items, data.total)
    applySnapshot(next)
    return next
  }

  async function ensurePage(page: number): Promise<ExecutionQueueSnapshot | null> {
    if (!snapshot.value || page < 1) return snapshot.value
    if (snapshot.value.pages[String(page)]) return snapshot.value
    return loadPage(page)
  }

  async function ensureAllLoaded(limit = MAX_PRELOAD_PAGES): Promise<void> {
    if (!snapshot.value) return
    const totalPages = executionQueuePageCount(snapshot.value)
    // 至少加载到当前页，保证按未通过范围计算位置时前缀完整。
    const target = Math.min(totalPages, Math.max(limit, snapshot.value.focusPage))
    for (let page = 1; page <= target; page += 1) {
      if (!snapshot.value?.pages[String(page)]) {
        await loadPage(page)
      }
    }
  }

  async function locate(focusId: number, pageHint: number): Promise<boolean> {
    // 先加载进入时列表所在页；再按页码顺序扫描，避免漏掉 pageHint 之后、上限之前的页。
    const firstCandidates = pageHint >= 1 ? [Math.floor(pageHint)] : []
    for (const page of firstCandidates) {
      if (!snapshot.value?.pages[String(page)]) await loadPage(page)
      if (snapshot.value && findExecutionQueuePlacement(snapshot.value, focusId)) return true
    }
    for (let page = 1; page <= MAX_PRELOAD_PAGES; page += 1) {
      if (!snapshot.value) break
      const totalPages = executionQueuePageCount(snapshot.value)
      if (snapshot.value.total > 0 && page > totalPages) break
      if (!snapshot.value.pages[String(page)]) await loadPage(page)
      if (snapshot.value && findExecutionQueuePlacement(snapshot.value, focusId)) return true
    }
    return Boolean(snapshot.value && findExecutionQueuePlacement(snapshot.value, focusId))
  }

  function isCompleteTriageSnapshot(snapshot: ExecutionQueueSnapshot): boolean {
    if (snapshot.source !== 'triage') return true
    const totalPages = executionQueuePageCount(snapshot)
    for (const key of Object.keys(snapshot.pages)) {
      const page = Number(key)
      if (!Number.isFinite(page) || page > totalPages) continue
      const expected =
        page < totalPages
          ? snapshot.pageSize
          : Math.max(0, snapshot.total - (totalPages - 1) * snapshot.pageSize)
      if ((snapshot.pages[key] ?? []).length !== expected) return false
    }
    return true
  }

  async function attach(options: AttachExecutionQueueOptions): Promise<void> {
    attachToken += 1
    const token = attachToken
    const source: ExecutionQueueSource = options.source === 'triage' ? 'triage' : 'executions'
    context = {
      source,
      projectId: Math.max(0, Number(options.projectId || 0)),
      taskId: Number(options.taskId),
      taskCode: options.taskCode ?? '',
      pageSize: Math.max(1, Number(options.pageSize || 30)),
      query: options.query ?? { ...DEFAULT_EXECUTION_QUEUE_QUERY },
      triageQuery:
        source === 'triage'
          ? { ...DEFAULT_TRIAGE_QUEUE_QUERY, ...(options.triageQuery ?? {}) }
          : null,
      triageView: source === 'triage' ? options.triageView ?? null : null,
    }
    scope.value = source === 'triage' || options.scope !== 'failed' ? 'all' : 'failed'
    failedTotal.value = options.failedTotal ?? null
    failedTotalRequest = null
    unlocated.value = false
    errorMessage.value = ''
    locating.value = true
    applySnapshot(null)

    let cached = readExecutionQueueSnapshot(
      context.projectId,
      context.taskId,
      context.query,
      context.source,
      context.triageQuery,
    )
    if (cached && cached.pageSize !== context.pageSize) cached = null
    if (cached && context.source === 'triage' && !isCompleteTriageSnapshot(cached)) cached = null
    if (cached && !findExecutionQueuePlacement(cached, options.focusId)) cached = null
    if (cached) {
      const focused = setExecutionQueueFocus(cached, options.focusId)
      applySnapshot(
        options.source === 'triage'
          ? { ...focused, triageView: options.triageView ?? focused.triageView }
          : focused,
      )
      locating.value = false
      bump()
      return
    }

    const empty = createExecutionQueueSnapshot({
      source: context.source,
      projectId: context.projectId,
      taskId: context.taskId,
      taskCode: context.taskCode,
      query: context.query,
      triageQuery: context.triageQuery,
      triageView: context.triageView,
      page: Math.max(1, options.pageHint || 1),
      pageSize: context.pageSize,
      total: 0,
      rows: [],
      focusId: options.focusId,
      failedTotal: options.failedTotal ?? null,
    })
    applySnapshot(empty)
    try {
      const found = await locate(options.focusId, options.pageHint)
      if (token !== attachToken) return
      if (!found) {
        unlocated.value = true
      } else if (snapshot.value) {
        applySnapshot(setExecutionQueueFocus(snapshot.value, options.focusId))
      }
    } catch (exc) {
      if (token !== attachToken) return
      unlocated.value = true
      errorMessage.value = exc instanceof Error ? exc.message : String(exc)
    } finally {
      if (token === attachToken) {
        locating.value = false
        bump()
      }
    }
  }

  async function ensureFailedTotal(): Promise<void> {
    if (!context || context.source === 'triage') return
    if (failedTotal.value !== null) return
    if (failedTotalRequest) {
      await failedTotalRequest
      return
    }
    const taskId = context.taskId
    const query = context.query
    const token = attachToken
    failedTotalRequest = (async () => {
      try {
        const base = executionQueueApiQuery(query)
        let total = 0
        if (query.status) {
          if (!isFailedExecution(query.status)) {
            total = 0
          } else {
            const data = await api.tasks.executions(taskId, {
              ...base,
              status: query.status,
              page: 1,
              page_size: 1,
            })
            total = data.total
          }
        } else {
          const pages = await Promise.all(
            FAILED_EXECUTION_STATUSES.map((status) =>
              api.tasks.executions(taskId, {
                ...base,
                status,
                page: 1,
                page_size: 1,
              }),
            ),
          )
          total = pages.reduce((sum, page) => sum + page.total, 0)
        }
        if (token !== attachToken) return
        failedTotal.value = total
        if (snapshot.value) {
          applySnapshot({ ...snapshot.value, failedTotal: total })
        }
      } catch {
        // 统计失败不影响翻看；抽屉显示「—」，范围内位置仍按已加载队列计算。
      } finally {
        failedTotalRequest = null
      }
    })()
    await failedTotalRequest
  }

  function selectPlacement(page: number, index: number): number | null {
    if (!snapshot.value) return null
    const rows = snapshot.value.pages[String(page)] ?? []
    const row = rows[index]
    if (!row) return null
    applySnapshot({
      ...snapshot.value,
      focusId: row.id,
      focusPage: page,
      focusIndex: index,
    })
    return row.id
  }

  function selectById(id: number): boolean {
    if (!snapshot.value) return false
    const placement = findExecutionQueuePlacement(snapshot.value, id)
    if (!placement) return false
    applySnapshot(setExecutionQueueFocus(snapshot.value, id))
    return true
  }

  async function move(direction: -1 | 1): Promise<number | null> {
    if (!snapshot.value || loadingDir.value) return null
    loadingDir.value = direction > 0 ? 'next' : 'prev'
    try {
      if (scope.value === 'failed') {
        const beforeMove = snapshot.value
        await ensureAllLoaded(Math.max(MAX_PRELOAD_PAGES, beforeMove.focusPage + 2))
        for (let guard = 0; guard < 4; guard += 1) {
          const currentSnapshot = snapshot.value
          if (!currentSnapshot) return null
          const placements = scopedExecutionQueuePlacements(currentSnapshot, 'failed')
          const index = placements.findIndex((item) => item.row.id === currentSnapshot.focusId)
          const target = placements[index + direction]
          if (target) return selectPlacement(target.page, target.index)
          if (direction < 0) return null
          if (loadedExecutionQueuePageCount(currentSnapshot) >= executionQueuePageCount(currentSnapshot)) {
            return null
          }
          const highestPage = Math.max(
            0,
            ...Object.keys(currentSnapshot.pages)
              .map(Number)
              .filter((page) => Number.isFinite(page)),
          )
          if (!(await ensurePage(highestPage + 1))) return null
        }
        return null
      }

      const current = snapshot.value
      const placement = findExecutionQueuePlacement(current, current.focusId)
      if (!placement) return null
      let page = placement.page
      let index = placement.index + direction
      const totalPages = executionQueuePageCount(current)

      for (let guard = 0; guard <= totalPages + 1; guard += 1) {
        const rows = snapshot.value?.pages[String(page)] ?? []
        if (index >= 0 && index < rows.length) {
          return selectPlacement(page, index)
        }
        if (direction > 0) {
          if (page >= totalPages) return null
          page += 1
        } else {
          if (page <= 1) return null
          page -= 1
        }
        if (!snapshot.value) return null
        if (!snapshot.value.pages[String(page)]) await ensurePage(page)
        if (!snapshot.value) return null
        const nextRows = snapshot.value.pages[String(page)] ?? []
        index = direction > 0 ? 0 : nextRows.length - 1
      }
      return null
    } finally {
      loadingDir.value = null
      bump()
    }
  }

  async function activateScope(next: ExecutionQueueScope): Promise<number | null> {
    if (context?.source === 'triage') {
      scope.value = 'all'
      bump()
      return null
    }
    scope.value = next
    if (next === 'failed') {
      if (!snapshot.value) return null
      await ensureAllLoaded()
      await ensureFailedTotal()
      if (!snapshot.value) return null
      const placements = scopedExecutionQueuePlacements(snapshot.value, 'failed')
      const currentId = snapshot.value.focusId
      if (placements.some((item) => item.row.id === currentId)) return null
      const current = findExecutionQueuePlacement(snapshot.value, currentId)
      const target =
        placements.find(
          (item) =>
            !current ||
            item.page > current.page ||
            (item.page === current.page && item.index > current.index),
        ) ?? placements[0]
      if (!target) return null
      return selectPlacement(target.page, target.index)
    }
    bump()
    return null
  }

  async function ensureScopeTarget(): Promise<number | null> {
    if (context?.source === 'triage' || scope.value !== 'failed') return null
    const currentSnapshot = snapshot.value
    if (!currentSnapshot) return null
    await ensureAllLoaded()
    const loaded = snapshot.value
    if (!loaded) return null
    const placements = scopedExecutionQueuePlacements(loaded, 'failed')
    if (placements.some((item) => item.row.id === loaded.focusId)) return null
    const current = findExecutionQueuePlacement(loaded, loaded.focusId)
    const target =
      placements.find(
        (item) =>
          !current ||
          item.page > current.page ||
          (item.page === current.page && item.index > current.index),
      ) ?? placements[0]
    if (!target) return null
    return selectPlacement(target.page, target.index)
  }

  async function loadMore(): Promise<boolean> {
    if (!snapshot.value || loadingMore.value) return false
    const totalPages = executionQueuePageCount(snapshot.value)
    const nextPage = Object.keys(snapshot.value.pages)
      .map(Number)
      .sort((left, right) => left - right)
      .reduce((found, page) => (found === page ? page + 1 : found), 1)
    if (nextPage > totalPages) return false
    loadingMore.value = true
    try {
      await ensurePage(nextPage)
      return true
    } finally {
      loadingMore.value = false
      bump()
    }
  }

  function updateRow(row: ExecutionQueueRowSource): void {
    if (!snapshot.value) return
    const previous = findExecutionQueuePlacement(snapshot.value, Number(row.id))?.row
    const next = replaceExecutionQueueRow(snapshot.value, row)
    if (next === snapshot.value) return
    const wasFailed = previous ? isFailedExecution(previous.status) : false
    const nowFailed = isFailedExecution(row.status)
    let nextFailedTotal = failedTotal.value
    if (nextFailedTotal !== null && wasFailed !== nowFailed) {
      nextFailedTotal = Math.max(0, nextFailedTotal + (nowFailed ? 1 : -1))
    }
    applySnapshot(nextFailedTotal === null ? next : { ...next, failedTotal: nextFailedTotal })
  }

  const positionInfo = computed(() =>
    snapshot.value
      ? executionQueuePosition(snapshot.value, scope.value)
      : { position: 0, total: 0, inScope: false, atStart: true, atEnd: true },
  )

  const focusRow = computed<ExecutionQueueRow | null>(() => {
    if (!snapshot.value) return null
    return findExecutionQueuePlacement(snapshot.value, snapshot.value.focusId)?.row ?? null
  })

  const drawerRows = computed<ExecutionQueueRow[]>(() => {
    if (!snapshot.value) return []
    return scopedExecutionQueuePlacements(snapshot.value, scope.value).map((item) => item.row)
  })

  const loadedPages = computed(() =>
    snapshot.value ? loadedExecutionQueuePageCount(snapshot.value) : 0,
  )
  const pageCount = computed(() =>
    snapshot.value ? executionQueuePageCount(snapshot.value) : 0,
  )
  const allTotal = computed(() => snapshot.value?.total ?? 0)

  function backQuery(): Record<string, string> {
    if (snapshot.value?.source === 'triage' && snapshot.value.triageQuery) {
      return buildTriageProcessingQuery({
        page: snapshot.value.focusPage,
        pageSize: snapshot.value.pageSize,
        view: snapshot.value.triageView ?? 'table',
        query: snapshot.value.triageQuery,
        focusId: snapshot.value.focusId,
      })
    }
    if (snapshot.value) {
      return buildExecutionQueueRouteQuery({
        taskId: snapshot.value.taskId,
        page: snapshot.value.focusPage,
        pageSize: snapshot.value.pageSize,
        scope: scope.value,
        focusId: snapshot.value.focusId,
        query: snapshot.value.query,
      })
    }
    if (context) {
      if (context.source === 'triage') {
        return buildTriageProcessingQuery({
          page: 1,
          pageSize: context.pageSize,
          view: context.triageView ?? 'table',
          query: context.triageQuery ?? DEFAULT_TRIAGE_QUEUE_QUERY,
        })
      }
      return buildExecutionQueueRouteQuery({
        taskId: context.taskId,
        page: 1,
        pageSize: context.pageSize,
        scope: scope.value,
        query: context.query,
      })
    }
    return {}
  }

  function querySignature(): string {
    return context ? executionQueueQuerySignature(context.query) : ''
  }

  function reset(): void {
    attachToken += 1
    context = null
    failedTotalRequest = null
    applySnapshot(null)
    scope.value = 'all'
    failedTotal.value = null
    locating.value = false
    unlocated.value = false
    loadingDir.value = null
    loadingMore.value = false
    errorMessage.value = ''
  }

  return {
    snapshot,
    scope,
    failedTotal,
    locating,
    unlocated,
    loadingDir,
    loadingMore,
    errorMessage,
    revision,
    attached,
    positionInfo,
    focusRow,
    drawerRows,
    loadedPages,
    pageCount,
    allTotal,
    attach,
    move,
    activateScope,
    ensureScopeTarget,
    ensureFailedTotal,
    preload: ensureAllLoaded,
    loadMore,
    selectById,
    updateRow,
    backQuery,
    querySignature,
    reset,
  }
}
