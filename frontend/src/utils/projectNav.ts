/**
 * 项目内导航路径拼接（ARCH-001 审计修复 P0-11）。
 *
 * 侧边栏项目内链接必须显式携带当前 Tab 的项目前缀 `/p/<code>/...`，
 * 不再依赖 localStorage「上次项目」记忆对裸路径做重定向，杜绝跨 Tab 租户串台。
 */
export function projectNavPath(itemPath: string, projectCode: string | null | undefined): string {
  if (!projectCode) return itemPath
  if (itemPath === '/' || itemPath === '') return `/p/${projectCode}/dashboard`
  const suffix = itemPath.startsWith('/') ? itemPath : `/${itemPath}`
  return `/p/${projectCode}${suffix.replace(/\/$/, '')}`
}

/**
 * 面包屑链接路径（ARCH-001 审计尾项 FIX-07）。
 *
 * 项目工作区下的裸路径（如 '/tasks'、'/cases/12'）显式拼接当前 Tab 的项目前缀，
 * 禁止点击后落入 router.ts 的裸路径重定向、读取 localStorage「上次项目」跳到另一个 Tab 的项目。
 * 已携带 /p/<code> 前缀或平台级 /admin 路径原样返回。
 */
export function projectCrumbPath(to: string, projectCode: string | null | undefined): string {
  if (/^\/p\/[^/]+(\/|$)/.test(to)) return to
  if (to === '/admin' || to.startsWith('/admin/')) return to
  return projectNavPath(to, projectCode)
}
