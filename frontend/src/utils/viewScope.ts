/**
 * 路由组件实例的作用域 key（R2 FINAL-37）。
 *
 * 跨项目访问同一路由（如 `/p/proj-a/cases` → `/p/proj-b/cases`）时，Vue Router 会复用
 * 同一个组件实例，旧实例不会重新挂载、也不会拉取新项目数据。以「项目上下文 + 路由名」
 * 作为 `:key` 强制重新挂载；**不含 query**，避免同页筛选 / 分页变化导致表单整页重建。
 */
export interface ViewScopeInput {
  /** 当前项目 ID（优先）；无项目上下文时回退路由参数中的项目编码 */
  projectId?: number | null
  /** 路由参数中的项目编码（/p/:projectCode/...） */
  routeProjectCode?: string | null
  /** 路由名；缺省回退路由路径 */
  routeName?: string | symbol | null
  routePath?: string
}

export function viewScopeKey(input: ViewScopeInput): string {
  const projectKey = String(
    input.projectId ?? (input.routeProjectCode ? input.routeProjectCode : 'platform'),
  )
  const routeKey = String(
    (typeof input.routeName === 'string' && input.routeName) || input.routePath || 'route',
  )
  return `${projectKey}:${routeKey}`
}
